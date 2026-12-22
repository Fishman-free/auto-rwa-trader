"""回填最近 N 天的资金费历史（只写 market 表，mark 记 0，只用于历史量计算）。

给「过去 14 天方向一致」（潘岩 H）和「两周较弱一周」（陈子轩 S5）这两套策略准备输入。
只回填 Binance / Bybit / Gate / OKX / Bitget / Hyperliquid；Lighter 的公开历史费率单位不同，不回填。

用法：
  python scripts/backfill_history.py --days 14 [--data-dir data/paper] [--strategy all]
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader import strategies, venues  # noqa: E402
from rwa_trader.engine import load_config  # noqa: E402
from rwa_trader.store import Store  # noqa: E402

DAY_MS = 86_400_000


def _ms_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def fetch_events(venue: str, symbol: str, start_ms: int, proxy: str = "") -> list[tuple[int, float]]:
    """返回 (时间戳毫秒, 每次结算费率) 列表。"""
    out: list[tuple[int, float]] = []
    if venue == "binance":
        d = venues.get_json(
            f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}"
            f"&startTime={start_ms}&limit=1000", proxy=proxy)
        for x in d:
            r = _num(x.get("fundingRate"))
            if r is not None:
                out.append((int(x["fundingTime"]), r))
    elif venue == "bybit":
        end = start_ms + 200 * 8 * 3600 * 1000
        d = venues.get_json(
            f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={symbol}"
            f"&startTime={start_ms}&endTime={end}&limit=200", proxy=proxy)
        for x in d.get("result", {}).get("list", []):
            r = _num(x.get("fundingRate"))
            if r is not None:
                out.append((int(x["fundingRateTimestamp"]), r))
    elif venue == "gate":
        d = venues.get_json(
            f"https://api.gateio.ws/api/v4/futures/usdt/funding_rate?contract={symbol}"
            f"&from={start_ms // 1000}&limit=200", proxy=proxy)
        for x in d:
            r = _num(x.get("r"))
            if r is not None:
                out.append((int(x["t"]) * 1000, r))
    elif venue == "okx":
        d = venues.get_json(
            f"https://www.okx.com/api/v5/public/funding-rate-history?instId={symbol}&limit=100",
            proxy=proxy)
        for x in d.get("data", []):
            r = _num(x.get("realizedRate") if x.get("realizedRate") not in (None, "") else x.get("fundingRate"))
            if r is not None:
                out.append((int(x["fundingTime"]), r))
    elif venue == "bitget":
        url = (f"https://api.bitget.com/api/v2/mix/market/history-fund-rate?symbol={symbol}"
               f"&productType=USDT-FUTURES&pageSize=100")
        d = venues.get_json(url, proxy=proxy)
        for x in d.get("data", []):
            r = _num(x.get("fundingRate"))
            if r is not None:
                out.append((int(x["fundingTime"]), r))
    elif venue == "hyperliquid":
        d = venues.get_json("https://api.hyperliquid.xyz/info",
                            body={"type": "fundingHistory", "coin": symbol, "startTime": start_ms},
                            proxy=proxy)
        for x in d:
            r = _num(x.get("fundingRate"))
            if r is not None:
                out.append((int(x["time"]), r))
    return out


def daily_rows(events: list[tuple[int, float]], days: set[str]) -> list[tuple[str, float, int]]:
    """把事件按 UTC 日汇总成 (day, 当日平均每次费率, 当日结算次数)。"""
    bucket: dict[str, list[float]] = {}
    for ts, r in events:
        d = _ms_day(ts)
        if d in days:
            bucket.setdefault(d, []).append(r)
    out = []
    for d, rs in bucket.items():
        if len(rs) >= 1:
            out.append((d, sum(rs) / len(rs), len(rs)))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--strategy", default="all")
    ap.add_argument("--config", default=str(ROOT / "config" / "config.json"))
    a = ap.parse_args(argv)
    base = load_config(a.config)
    ids = strategies.ORDER if a.strategy == "all" else [a.strategy]
    ddir = strategies.data_dir(a.data_dir)

    today = datetime.now(timezone.utc).date()
    days = {(today - timedelta(days=i)).isoformat() for i in range(1, a.days + 1)}
    start_ms = int((datetime.now(timezone.utc) - timedelta(days=a.days + 1)).timestamp() * 1000)

    # 标的名从最新的 market 快照里取（哪个所有哪些合约以下单前一次运行为准）
    syms = None
    for sid in ids:
        st = Store(strategies.db_path(sid, ddir))
        try:
            rows = st.q("SELECT venue, underlying, symbol FROM market WHERE day = "
                        "(SELECT MAX(day) FROM market)")
            if rows:
                syms = [(r["venue"], r["underlying"], r["symbol"]) for r in rows
                        if r["venue"] != "lighter"]
            st.close()
        finally:
            pass
        if syms:
            break
    if not syms:
        fx = ROOT / "data" / "fixtures" / "snapshot_2026-12-20_all7.json"
        if fx.exists():
            rows = json.loads(fx.read_text(encoding="utf-8"))
            syms = [(r["venue"], r["underlying"], r["symbol"]) for r in rows
                    if r["venue"] != "lighter"]
    if not syms:
        print("没有 market 快照也没有离线快照，先跑一次 run_daily")
        return 2

    from concurrent.futures import ThreadPoolExecutor
    proxy = base.get("proxy") or ("http://127.0.0.1:7897" if venues._local_proxy_open() else "")
    t0 = time.time()

    def job(item):
        v, u, s = item
        try:
            ev = fetch_events(v, s, start_ms, proxy)
        except Exception as e:  # 单个失败不影响整体
            return (v, u, s, [], f"{type(e).__name__}: {e}")
        return (v, u, s, daily_rows(ev, days), None)

    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(job, syms))
    ok = sum(1 for x in res if x[4] is None and x[3])
    fails = [f"{x[0]}:{x[1]} {x[4]}" for x in res if x[4]][:5]
    print(f"symbols={len(res)} ok={ok} fail={len(res)-ok} {time.time()-t0:.0f}s", fails)

    for sid in ids:
        st = Store(strategies.db_path(sid, ddir))
        n = 0
        for v, u, s, drows, err in res:
            for d, rate, cnt in drows:
                # 预热记录无价格，不能替换已结算日快照或给回放事后补腿。
                cur = st.db.execute("INSERT OR IGNORE INTO market SELECT ?,?,?,?,?,?,?,? "
                                    "WHERE NOT EXISTS (SELECT 1 FROM nav WHERE day=?)",
                                    (d, v, u, s, rate, float(cnt), 0.0, 0.0, d))
                n += cur.rowcount
        st.close()
        print(sid, "rows", n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
