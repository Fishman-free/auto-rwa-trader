"""Resident paper-only settlement, reusing the dashboard's live snapshots."""
from datetime import datetime, timezone
from threading import Event, Thread

from . import strategies, realtime, engine
from .store import Store


def tick(today, done, settle):
    results = {}
    for sid in strategies.ORDER:
        if done.get(sid) == today:
            continue
        try:
            state = settle(sid, today)
        except Exception as exc:
            state = type(exc).__name__
        if state in ('ok', 'skipped'):
            done[sid] = today
        results[sid] = state
    return results


def utc_day():
    return datetime.now(timezone.utc).date().isoformat()


class Resident:
    def __init__(self, cfg, data_dir, feed):
        if cfg.get('mode') != 'paper':
            raise ValueError('paper only')
        self.cfg, self.data_dir, self.feed = cfg, data_dir, feed
        self.stop = Event()
        self.state = {'enabled': True, 'status': 'starting'}
        self.thread = Thread(target=self.run, name='paper-resident', daemon=True)

    def settle(self, sid, today):
        st = Store(strategies.db_path(sid, self.data_dir))
        try:
            if st.q('SELECT 1 FROM nav WHERE day>=?', (today,)):
                return 'skipped'
            snap = self.feed.snapshot()
            if not realtime.ready(snap):
                return 'waiting_market'
            if self.stop.is_set() or utc_day() != today:
                return 'deferred'
            cfg = strategies.strategy_cfg(self.cfg, sid)
            return engine.run_day(cfg, st, today, snapshot=snap)['status']
        finally:
            st.close()

    def run(self):
        done = {}
        while not self.stop.is_set():
            today = utc_day()
            attempt = tick(today, done, self.settle)
            pending = {k: v for k, v in attempt.items() if done.get(k) != today}
            self.state = dict(enabled=True, day=today, pending=pending,
                              heartbeat=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                              status='retry' if pending else 'settled')
            self.stop.wait(60)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=10)
