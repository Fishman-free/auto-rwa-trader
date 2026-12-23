"""离线比对 Bybit 多腿与 Bitget 空腿：固定名义，UTC 整点周期，左开右闭。"""
import argparse
import csv
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader.settlements import bridge, utc_ms  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bybit', type=Path)
    parser.add_argument('bitget', type=Path)
    parser.add_argument('--symbols', nargs=2, required=True)
    parser.add_argument('--hours', nargs=2, type=int, required=True)
    parser.add_argument('--window', nargs=2, type=datetime.fromisoformat, required=True)
    parser.add_argument('--notional', type=Decimal, required=True)
    args = parser.parse_args()
    if any(t.tzinfo is None for t in args.window):
        parser.error('时间必须带时区')
    a,b = [json.loads(p.read_text(encoding='utf-8-sig')) for p in (args.bybit,args.bitget)]
    start, end = map(utc_ms, args.window)
    long_ms, short_ms = (h*3600000 for h in args.hours)
    rows = bridge(a['rows'] if 'rows' in a else a['result']['list'], b['rows'] if 'rows' in b else b['data'],
                  args.symbols[0], args.symbols[1], start, end, long_ms, short_ms, args.notional)
    writer = csv.DictWriter(sys.stdout, fieldnames=['utc','long_rate','short_rate','net_usd'],lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    print('fixed_notional_usd', sum((Decimal(str(r['net_usd'])) for r in rows), Decimal(0)), file=sys.stderr)


if __name__ == '__main__':
    main()
