"""启动看板：python scripts/serve_dashboard.py [--port 8788] [--db data/trader.db]"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader.dashboard import serve  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "trader.db"))
    ap.add_argument("--config", default=str(ROOT / "config" / "config.json"))
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument('--always-on', action='store_true', help='常驻检查当日纸面日结和调参')
    a = ap.parse_args()
    serve(a.db, a.port, a.host, a.config, always_on=a.always_on)
