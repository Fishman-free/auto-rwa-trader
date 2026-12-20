"""每日一次：取行情、发现信号、纸面记账、周度自优化。

每个策略一个模拟盘账户，默认按 strategies.py 里的全部策略各跑一次：
  python scripts/run_daily.py                     # 实时行情，全部策略，写入 data/paper/<id>.db
  python scripts/run_daily.py --strategy ma_netcarry
  python scripts/run_daily.py --fixture data/fixtures/snapshot_2026-12-20_all7.json --day 2026-12-20
  python scripts/run_daily.py --list
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader import strategies, venues  # noqa: E402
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
    ap.add_argument("--force", action="store_true", help="该日已记账也重跑（慎用）")
    ap.add_argument("--list", action="store_true", help="列出策略")
    a = ap.parse_args(argv)

    if a.list:
        for sid in strategies.ORDER:
            m = strategies.meta(sid)
            print(sid, "|", m["owner"], "|", m["title"])
        return 0

    ids = strategies.ORDER if a.strategy == "all" else [a.strategy]
    for sid in ids:
        if sid not in strategies.STRATEGIES:
            print(f"unknown strategy: {sid}; available: {', '.join(strategies.ORDER)}")
            return 2

    base = load_config(a.config)
    rows, errors = None, []
    if a.fixture:
        rows = venues.load_fixture(Path(a.fixture))
    else:
        rows, errors = venues.fetch_live(strategies.strategy_cfg(base, ids[0]))
        for e in errors:
            print("warn:", e)

    results = []
    for sid in ids:
        cfg = strategies.strategy_cfg(base, sid)
        db = Path(a.db) if (a.db and len(ids) == 1) else strategies.db_path(sid, a.data_dir)
        st = Store(db)
        try:
            res = run_day(cfg, st, day=a.day, rows=rows, force=a.force)
            res["strategy"] = sid
            results.append(res)
        finally:
            st.close()
    print(json.dumps(results if len(results) > 1 else results[0], ensure_ascii=False, default=str))
    bad = [r for r in results if r.get("status") not in ("ok", "skipped")]
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
