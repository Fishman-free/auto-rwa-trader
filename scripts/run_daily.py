"""每日一次：取行情、发现信号、纸面记账、周度自优化。退出码 0 成功，1 失败。

示例：
  python scripts/run_daily.py                      # 实时行情，写入 data/trader.db
  python scripts/run_daily.py --fixture data/fixtures/snapshot_2026-12-20.json --day 2026-12-20
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader.engine import load_config, run_day  # noqa: E402
from rwa_trader.store import Store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "trader.db"))
    ap.add_argument("--config", default=str(ROOT / "config" / "config.json"))
    ap.add_argument("--day", default=None, help="UTC 日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--fixture", default=None, help="离线行情快照 JSON")
    ap.add_argument("--force", action="store_true", help="该日已记账也重跑（慎用）")
    a = ap.parse_args()
    cfg = load_config(a.config)
    st = Store(a.db)
    try:
        res = run_day(cfg, st, day=a.day, fixture=a.fixture, force=a.force)
        print(json.dumps(res, ensure_ascii=False, default=str))
        return 0 if res.get("status") in ("ok", "skipped") else 1
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
