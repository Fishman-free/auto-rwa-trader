"""行情适配：从各交易所公开接口取资金费、标记价、24h 成交额并统一成一张表。

统一字段：venue, underlying, symbol, rate（每次结算的小数）, settlements_per_day,
mark, volume_usd_24h。只读公开行情，不需要密钥，不下单。
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

TIMEOUT = 30


def _opener(proxy: str = ""):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def get_json(url: str, body: dict | None = None, proxy: str = "", timeout: int = TIMEOUT):
    data = None if body is None else json.dumps(body).encode("utf-8")
    last = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": "rwa-trader/1.0", "Content-Type": "application/json"})
        try:
            with _opener(proxy).open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # SSL 断流/超时：重试两次
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _binance(cfg):
    proxy = cfg.get("proxy", "")
    base = "https://fapi.binance.com"
    px = get_json(base + "/fapi/v1/premiumIndex", proxy=proxy)
    vol = {}
    try:
        for t in get_json(base + "/fapi/v1/ticker/24hr", proxy=proxy):
            vol[t["symbol"]] = _f(t.get("quoteVolume")) or 0.0
    except Exception:  # 成交量拿不到不阻断信号
        pass
    interval: dict[str, float] = {}
    try:  # 个别合约（如韩股永续）资金费间隔不是 8 小时，以交易所公告为准
        for t in get_json(base + "/fapi/v1/fundingInfo", proxy=proxy):
            h = _f(t.get("fundingIntervalHours"))
            if h:
                interval[t["symbol"]] = h
    except Exception:
        pass
    rows = []
    for x in px:
        s = x.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        u = s[:-4]
        if u not in cfg["universe"]:
            continue
        hours = interval.get(s)
        rows.append(dict(venue="binance", underlying=u, symbol=s,
                         rate=_f(x.get("lastFundingRate")),
                         settlements_per_day=(24.0 / hours if hours
                                              else cfg["settlements_per_day"]["binance"]),
                         mark=_f(x.get("markPrice")), volume_usd_24h=vol.get(s, 0.0)))
    return rows


def _bybit(cfg):
    proxy = cfg.get("proxy", "")
    y = get_json("https://api.bybit.com/v5/market/tickers?category=linear", proxy=proxy)
    rows = []
    for x in y.get("result", {}).get("list", []):
        s = x.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        u = s[:-4]
        if u not in cfg["universe"]:
            continue
        rows.append(dict(venue="bybit", underlying=u, symbol=s,
                         rate=_f(x.get("fundingRate")),
                         settlements_per_day=cfg["settlements_per_day"]["bybit"],
                         mark=_f(x.get("markPrice")),
                         volume_usd_24h=_f(x.get("turnover24h")) or 0.0))
    return rows


def _gate(cfg):
    proxy = cfg.get("proxy", "")
    g = get_json("https://api.gateio.ws/api/v4/futures/usdt/tickers", proxy=proxy)
    rows = []
    for x in g:
        c = x.get("contract", "")
        if not c.endswith("_USDT"):
            continue
        u = c[:-5]
        if u not in cfg["universe"]:
            continue
        rows.append(dict(venue="gate", underlying=u, symbol=c,
                         rate=_f(x.get("funding_rate")),
                         settlements_per_day=cfg["settlements_per_day"]["gate"],
                         mark=_f(x.get("mark_price")),
                         volume_usd_24h=_f(x.get("volume_24h_settle")) or 0.0))
    return rows


def _okx(cfg):
    proxy = cfg.get("proxy", "")
    from concurrent.futures import ThreadPoolExecutor
    ins = get_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP", proxy=proxy)
    try:
        tk = get_json("https://www.okx.com/api/v5/market/tickers?instType=SWAP", proxy=proxy)
        last = {t["instId"]: _f(t.get("last")) for t in tk.get("data", [])}
    except Exception:
        last = {}
    insts = [x["instId"] for x in ins.get("data", [])
             if x.get("instId", "").endswith("-USDT-SWAP")
             and x["instId"].split("-")[0] in cfg["universe"]]

    def one(inst):
        try:
            fr = get_json("https://www.okx.com/api/v5/public/funding-rate?instId=" + inst,
                          proxy=proxy, timeout=15)
            d = (fr.get("data") or [{}])[0]
            return inst, _f(d.get("fundingRate"))
        except Exception:
            return inst, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        rates = dict(ex.map(one, insts))
    rows = []
    for inst in insts:
        rows.append(dict(venue="okx", underlying=inst.split("-")[0], symbol=inst,
                         rate=rates.get(inst),
                         settlements_per_day=cfg["settlements_per_day"].get("okx", 3),
                         mark=last.get(inst), volume_usd_24h=0.0))
    return rows


def _bitget(cfg):
    proxy = cfg.get("proxy", "")
    y = get_json("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES",
                 proxy=proxy)
    rows = []
    for x in y.get("data") or []:
        s = x.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        u = s[:-4]
        if u not in cfg["universe"]:
            continue
        rows.append(dict(venue="bitget", underlying=u, symbol=s,
                         rate=_f(x.get("fundingRate")),
                         settlements_per_day=cfg["settlements_per_day"]["bitget"],
                         mark=_f(x.get("markPrice") or x.get("lastPr")),
                         volume_usd_24h=_f(x.get("usdtVolume")) or 0.0))
    return rows


def _hyperliquid(cfg):
    """Hyperliquid 资金费为每小时；股票/ETF 永续在 xyz 子所，主所另有 PAXG 等。"""
    proxy = cfg.get("proxy", "")
    rows = []
    for dex in (None, "xyz"):
        body = {"type": "metaAndAssetCtxs"}
        if dex:
            body["dex"] = dex
        h = get_json("https://api.hyperliquid.xyz/info", body=body, proxy=proxy)
        meta, ctxs = h[0], h[1]
        for i, u in enumerate(meta.get("universe", [])):
            name = u["name"]
            asset = name.split(":", 1)[1] if ":" in name else name
            if asset not in cfg["universe"] or i >= len(ctxs):
                continue
            c = ctxs[i]
            rows.append(dict(venue="hyperliquid", underlying=asset, symbol=name,
                             rate=_f(c.get("funding")),
                             settlements_per_day=cfg["settlements_per_day"]["hyperliquid"],
                             mark=_f(c.get("markPx")),
                             volume_usd_24h=_f(c.get("dayNtlVlm")) or 0.0))
    return rows


def _lighter(cfg):
    """Lighter 只有资金费与订单簿；标记价取盘口最优买卖中价，成交额未知记 0（不过滤）。"""
    proxy = cfg.get("proxy", "")
    from concurrent.futures import ThreadPoolExecutor
    base = "https://mainnet.zklighter.elliot.ai/api/v1"
    fr = get_json(base + "/funding-rates", proxy=proxy)
    ob = get_json(base + "/orderBooks", proxy=proxy)
    mids = {o["symbol"]: o.get("market_id") for o in ob.get("order_books", [])
            if o.get("market_type") == "perp" and o.get("status") == "active"}
    syms = []
    for x in fr.get("funding_rates", []):
        if x.get("exchange") == "lighter" and x.get("symbol") in cfg["universe"] \
                and x.get("symbol") in mids:
            syms.append((x["symbol"], _f(x.get("rate"))))

    def mid(item):
        u, _ = item
        try:
            bk = get_json(f"{base}/orderBookOrders?market_id={mids[u]}&limit=1",
                          proxy=proxy, timeout=10)
            asks, bids = bk.get("asks") or [], bk.get("bids") or []
            if asks and bids:
                return u, (_f(asks[0]["price"]) + _f(bids[0]["price"])) / 2.0
        except Exception:
            pass
        return u, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        marks = dict(ex.map(mid, syms))
    return [dict(venue="lighter", underlying=u, symbol=u, rate=rate,
                 settlements_per_day=cfg["settlements_per_day"]["lighter"],
                 mark=marks.get(u), volume_usd_24h=0.0) for u, rate in syms]


FETCHERS = {"binance": _binance, "bybit": _bybit, "gate": _gate, "okx": _okx,
            "bitget": _bitget, "hyperliquid": _hyperliquid, "lighter": _lighter}


def _local_proxy_open() -> bool:
    """本机 Clash 默认端口探活；探测失败不用代理。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", 7897), timeout=0.5):
            return True
    except OSError:
        return False


def fetch_live(cfg: dict) -> tuple[list[dict], list[str]]:
    rows, errors = [], []
    if not cfg.get("proxy") and _local_proxy_open():
        cfg = dict(cfg, proxy="http://127.0.0.1:7897")
    for v in cfg["venues"]:
        fn = FETCHERS.get(v)
        if not fn:
            errors.append(f"unknown venue {v}")
            continue
        try:
            rows.extend(fn(cfg))
        except Exception as e:  # 一个所失败不影响其它所
            errors.append(f"{v}: {type(e).__name__}: {e}")
    for r in rows:
        if r["rate"] is None or r["mark"] is None:
            r["ok"] = False
        else:
            r["ok"] = True
    if errors:
        print("warn:", "; ".join(errors))
    return [r for r in rows if r["ok"]], errors


def load_fixture(path: Path) -> list[dict]:
    with Path(path).open(encoding="utf-8") as f:
        rows = json.load(f)
    for r in rows:
        r["ok"] = True
    return rows
