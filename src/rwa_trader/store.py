"""SQLite 存储：交易日志、候选、持仓、成交、净值、参数、优化记录。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(day TEXT PRIMARY KEY, started_at TEXT, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS market(day TEXT, venue TEXT, underlying TEXT, symbol TEXT,
    rate REAL, settlements_per_day REAL, mark REAL, volume REAL,
    PRIMARY KEY(day, venue, symbol));
CREATE TABLE IF NOT EXISTS candidates(day TEXT, underlying TEXT, long_venue TEXT, short_venue TEXT,
    gross_apr REAL, cost_apr REAL, net_apr REAL, basis_bp REAL,
    long_symbol TEXT, short_symbol TEXT, long_mark REAL, short_mark REAL,
    history_days INTEGER, persistence REAL, weak_week_apr REAL,
    PRIMARY KEY(day, underlying));
CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY AUTOINCREMENT,
    underlying TEXT, long_venue TEXT, short_venue TEXT, notional REAL,
    entry_day TEXT, entry_long_mark REAL, entry_short_mark REAL,
    status TEXT DEFAULT 'open', exit_day TEXT,
    entry_fee REAL, exit_fee REAL, funding_accrued REAL DEFAULT 0,
    price_pnl REAL DEFAULT 0, realized_pnl REAL DEFAULT 0, close_reason TEXT);
CREATE TABLE IF NOT EXISTS fills(day TEXT, position_id INTEGER, leg TEXT, venue TEXT,
    side TEXT, notional REAL, mark REAL, fee REAL);
CREATE TABLE IF NOT EXISTS fill_quotes(day TEXT, position_id INTEGER, leg TEXT, venue TEXT,
    side TEXT, bid REAL, ask REAL, book_age_s REAL,
    PRIMARY KEY(day, position_id, leg, venue, side));
CREATE TABLE IF NOT EXISTS funding_ledger(day TEXT NOT NULL, position_id INTEGER NOT NULL,
    amount REAL NOT NULL, source TEXT NOT NULL, start_ms INTEGER, end_ms INTEGER,
    events_json TEXT NOT NULL, PRIMARY KEY(day, position_id));
CREATE TABLE IF NOT EXISTS nav(day TEXT PRIMARY KEY, nav REAL, cash REAL,
    unrealized REAL, gross_exposure REAL, note TEXT);
CREATE TABLE IF NOT EXISTS params(day TEXT PRIMARY KEY, params TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS optimize_log(day TEXT, chosen TEXT, adopted INTEGER,
    metric REAL, best_metric REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS opt_trials(day TEXT, rule TEXT, kind TEXT, data TEXT,
    sr REAL, weight INTEGER NOT NULL CHECK(weight>0));
CREATE TABLE IF NOT EXISTS opt_rounds(day TEXT PRIMARY KEY, end TEXT, rule TEXT, phase TEXT,
    baseline TEXT, chosen TEXT, detail TEXT, consumed TEXT);
CREATE TABLE IF NOT EXISTS opt_oos(day TEXT PRIMARY KEY, rule TEXT, frozen TEXT,
    candidate REAL NOT NULL, baseline REAL NOT NULL);
CREATE TABLE IF NOT EXISTS logs(day TEXT, level TEXT, msg TEXT);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(candidates)")}
        for name, typ in (("history_days", "INTEGER"), ("persistence", "REAL"),
                          ("weak_week_apr", "REAL")):
            if name not in cols:  # 老库补列
                self.db.execute(f"ALTER TABLE candidates ADD COLUMN {name} {typ}")
        self.db.commit()

    def q(self, sql: str, args=()):
        return self.db.execute(sql, args).fetchall()

    def x(self, sql: str, args=()):
        in_transaction = self.db.in_transaction
        self.db.execute(sql, args)
        if not in_transaction:
            self.db.commit()

    def close(self):
        self.db.commit()
        self.db.close()

    # ---- 常用读写 -------------------------------------------------------
    def log(self, day: str, level: str, msg: str):
        self.x("INSERT INTO logs VALUES(?,?,?)", (day, level, msg[:2000]))

    def get_param(self, key: str, default=None):
        rows = self.q("SELECT params FROM params ORDER BY day DESC LIMIT 1")
        if not rows:
            return default
        return json.loads(rows[0]["params"]).get(key, default)

    def save_params(self, day: str, params: dict, source: str):
        self.x("INSERT OR REPLACE INTO params VALUES(?,?,?)",
               (day, json.dumps(params, ensure_ascii=False), source))

    def open_positions(self):
        return [dict(r) for r in self.q("SELECT * FROM positions WHERE status='open'")]

    def record_funding(self, day, plan):
        """只在日结事务内追加逐仓明细（含零额）；提交与回滚由引擎统一处理。"""
        if not self.db.in_transaction:
            raise RuntimeError('资金费明细必须与日结共用事务')
        self.db.executemany(
            'INSERT INTO funding_ledger(day,position_id,amount,source,start_ms,end_ms,events_json) '
            'VALUES(?,?,?,?,?,?,?)',
            [(day, pid, item.amount, item.source, item.start_ms, item.end_ms,
              json.dumps(item.events, default=str, allow_nan=False)) for pid, item in plan.items()])

    def nav_series(self, limit: int = 400):
        return [dict(r) for r in self.q(
            "SELECT * FROM nav ORDER BY day DESC LIMIT ?", (limit,))][::-1]
