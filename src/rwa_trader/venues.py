"""行情适配：从各交易所公开接口取资金费、标记价、24h 成交额并统一成一张表。

统一字段：venue, underlying, symbol, rate（每次结算的小数）, settlements_per_day,
mark, volume_usd_24h。只读公开行情，不需要密钥，不下单。
"""
from __future__ import annotations

import json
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
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": "rwa-trader/1.0", "Content-Type": "application/json"})
    with _opener(proxy).open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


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
    rows = []
    for x in px:
        s = x.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        u = s[:-4]
        if u not in cfg["universe"]:
            continue
        rows.append(dict(venue="binance", underlying=u, symbol=s,
                         rate=_f(x.get("lastFundingRate")),
                         settlements_per_day=cfg["settlements_per_day"]["binance"],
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
    ins = get_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP", proxy=proxy)
    rows = []
    for x in ins.get("data", []):
        inst = x.get("instId", "")
        if not inst.endswith("-USDT-SWAP"):
            continue
        u = inst.split("-")[0]
        if u not in cfg["universe"]:
            continue
        try:
            fr = get_json("https://www.okx.com/api/v5/public/funding-rate?instId=" + inst,
                          proxy=proxy, timeout=15)
            d = (fr.get("data") or [{}])[0]
        except Exception:
            continue
        rows.append(dict(venue="okx", underlying=u, symbol=inst,
                         rate=_f(d.get("fundingRate")),
                         settlements_per_day=cfg["settlements_per_day"].get("okx", 3),
                         mark=_f(x.get("last")), volume_usd_24h=0.0))
    return rows


FETCHERS = {"binance": _binance, "bybit": _bybit, "gate": _gate, "okx": _okx}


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
