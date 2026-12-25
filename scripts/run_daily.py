"""每日一次：取行情、发现信号、纸面记账、周度自优化。

每个策略一个模拟盘账户，默认按 strategies.py 里的全部策略各跑一次：
  python scripts/run_daily.py                     # 实时行情，全部策略，写入 data/paper/<id>.db
  python scripts/run_daily.py --strategy ma_netcarry
  python scripts/run_daily.py --fixture data/fixtures/snapshot_2026-12-20_all7.json --day 2026-12-20
  python scripts/run_daily.py --list
"""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader import strategies, venues, realtime  # noqa: E402
from rwa_trader.engine import load_config, run_day  # noqa: E402
from rwa_trader.store import Store  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config" / "config.json"))
    ap.add_argument("--strategy", default="all",
                    help="all 或策略 id: " + ", ".join(strategies.ORDER))
    ap.add_argument("--data-dir", default=None, help="覆盖 data/paper 目录")
    ap.add_argument("--db", default=None, help="只跑单策略时指定自定义 db 路径")
    ap.add_argument("--day", default=None, help="UTC 日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--fixture", default=None, help="离线行情快照 JSON")
    ap.add_argument("--force", action="store_true", help="兼容旧命令；不重复结算已记账日")
    ap.add_argument("--list", action="store_true", help="列出策略")
    a = ap.parse_args(argv)

    if a.list:
        for sid in strategies.ORDER:
            m = strategies.meta(sid)
            print(m['code'], '|', m['title'], '|', m['note'])
        return 0

    ids = strategies.ORDER if a.strategy == "all" else [a.strategy]
    for sid in ids:
        if sid not in strategies.STRATEGIES:
            print(f"unknown strategy: {sid}; available: {', '.join(strategies.ORDER)}")
            return 2

    base = load_config(a.config)
    day = a.day or datetime.now(timezone.utc).date().isoformat()
    rows = venues.load_fixture(Path(a.fixture)) if a.fixture else None
    results = []
    with ExitStack() as stack:
        feed = None
        if rows is None:
            feed = realtime.Feed(base).start()
            stack.callback(feed.close)
        for sid in ids:
            cfg = strategies.strategy_cfg(base, sid)
            db = Path(a.db) if (a.db and len(ids) == 1) else strategies.db_path(sid, a.data_dir)
            st = Store(db)
            try:
                required = {(p[leg], p['underlying']) for p in st.open_positions()
                            for leg in ('long_venue', 'short_venue')}
                def settle():
                    snap = realtime.wait_ready(feed, required=required) if feed else None
                    return run_day(cfg, st, day=day, rows=rows, snapshot=snap, force=a.force)

                res = settle()
                if res.get('retry_market'):
                    # 历史请求期间失效的行情不能入账。仅重试一次，整户重新预检。
                    res = settle()
                res["strategy"] = sid
                results.append(res)
            finally:
                st.close()
    print(json.dumps(results if len(results) > 1 else results[0], ensure_ascii=False, default=str))
    bad = [r for r in results if r.get("status") not in ("ok", "skipped")]
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
