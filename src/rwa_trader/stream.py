"""Public CCXT Pro perpetual books and funding. No credentials or account APIs.

``mark`` is the WS mid (see price_source); age_s is the price age. Funding
has a separate age and TTL. REST alone can never produce a book or a row.
"""
from __future__ import annotations

import asyncio
import math
import threading
from time import monotonic, time

from . import venues

BOOK_TTL = 15
RATE_TTL = 150


class Feed:
    def __init__(self, cfg):
        self.venues = tuple(dict.fromkeys(cfg['venues']))
        self.universe = set(cfg['universe'])
        self.proxy = cfg.get('proxy')
        self._lock = threading.Lock()
        self._books = {}
        self._rates = {}
        self._errors = {}
        self._targets = {}
        self._thread = None
        self._stop = threading.Event()

    def _book(self, key, book, size):
        # CCXT mutates nested arrays on subsequent deltas. Freeze them here.
        stamp = book.get('timestamp')
        delay = max(0., time() - stamp / 1000) if stamp else 0.
        bids, asks = [tuple((float(q[0]), float(q[1]) * size) for q in book[side][:20])
                      for side in ('bids', 'asks')]
        valid = (delay <= BOOK_TTL and bids and asks and bids[0][0] < asks[0][0]
                 and all(x > 0 and math.isfinite(x) for level in bids + asks for x in level))
        with self._lock:
            if valid:
                self._books[key] = (monotonic() - delay, bids, asks)
            else:
                self._books.pop(key, None)

    def _rate(self, key, symbol, rate, hours, volume, source, *, mid=None):
        try:
            rate, hours, volume = float(rate), float(hours), float(volume or 0)
        except (TypeError, ValueError):
            return
        if not (0 < hours <= 24 and math.isfinite(rate) and math.isfinite(volume)):
            return
        row = dict(venue=key[0], underlying=key[1], symbol=symbol, rate=rate,
                   settlements_per_day=24 / hours, volume_usd_24h=volume,
                   rate_source=source, price_source='ws_mid', ok=True)
        with self._lock:
            self._rates[key] = monotonic(), row, mid

    def start(self):
        with self._lock:
            if not self._thread or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, daemon=True, name='rwa-feed')
                self._thread.start()
        return self

    def close(self):
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join()

    def _run(self):
        try:
            asyncio.run(self._main())
        finally:
            with self._lock:
                self._books.clear()
                self._rates.clear()
                self._errors.clear()
                self._targets.clear()

    def _connection_proxy(self):
        return self.proxy or ('http://127.0.0.1:7897' if venues._local_proxy_open() else None)

    async def _main(self):
        tasks = [asyncio.create_task(self._venue(v)) for v in self.venues]
        while not self._stop.is_set():
            await asyncio.sleep(.1)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _error(self, v, part, exc=None):
        with self._lock:
            if exc is None:
                self._errors.pop((v, part), None)
            else:
                # Never include URLs, proxy credentials or response bodies.
                self._errors[v, part] = f'{part}: {type(exc).__name__}'

    def _markets(self, v, markets):
        selected = {}
        for m in markets:
            if not m.get('swap') or m.get('active') is False:
                continue
            u = m['base']
            if v == 'hyperliquid':
                raw = m['baseName']
                u = raw.removeprefix('xyz:')
            elif v == 'lighter':
                raw = u
            elif m['settle'] == 'USDT':
                raw = m['id']
                if v in ('bybit', 'bitget'):
                    u = u.removesuffix('STOCK')
            else:
                continue
            if u in self.universe:
                selected[m['symbol']] = (u, raw, m)
        return selected

    async def _venue(self, v):
        delay = 1
        while True:
            exchange = None
            tasks = []
            try:
                import ccxt.pro as pro
                # 看板可能先于系统代理启动。每次重连重新探活，避免阻塞其他所的 WS。
                proxy = await asyncio.to_thread(self._connection_proxy)
                types = {'binance': ['linear'], 'bybit': ['linear'],
                         'hyperliquid': ['swap', 'hip3']}.get(v, ['swap'])
                cls = getattr(pro, 'binanceusdm' if v == 'binance' else v)
                exchange = cls({'httpsProxy': proxy, 'wsProxy': proxy, 'enableRateLimit': True,
                                'timeout': 15000, 'newUpdates': False,
                                'options': {'fetchMarkets': {'types': types, 'hip3': {'dexes': ['xyz']}}}})
                if v == 'lighter':
                    # Keep REST at 1 request/s, pace WS subscriptions at 5/s.
                    exchange.options.setdefault('ws', {})['cost'] = .2
                markets = self._markets(v, (await exchange.load_markets()).values())
                with self._lock:
                    self._targets[v] = len(markets)
                if not markets:
                    raise LookupError('no active swaps')
                self._error(v, 'stream')
                tasks.append(asyncio.create_task(self._funding(v, exchange, markets)))
                # Space out subscriptions and CCXT's initial depth snapshots. Each
                # symbol awaits its own event (no dropped simultaneous updates).
                for i, (symbol, (u, _, m)) in enumerate(markets.items()):
                    tasks.append(asyncio.create_task(self._watch(
                        v, exchange, symbol, u, float(m['contractSize']), i)))
                started = monotonic()
                try:
                    await asyncio.gather(*tasks)
                finally:
                    if monotonic() - started > 60:
                        delay = 1
            except Exception as exc:
                self._error(v, 'stream', exc)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if exchange:
                    try:
                        await asyncio.wait_for(exchange.close(), 5)
                    except Exception as exc:
                        self._error(v, 'stream', exc)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def _watch(self, v, exchange, symbol, u, size, index):
        await asyncio.sleep(index * (.16 if v in ('binance', 'bitget') else .09))
        limit = {'bybit': 50, 'okx': 5, 'bitget': 15}.get(v, 20)
        if v in ('binance', 'gate'):
            # CCXT may resolve the first call from a REST seed; require a delta.
            await asyncio.wait_for(exchange.watch_order_book(symbol, limit), 120)
        while True:
            book = await asyncio.wait_for(exchange.watch_order_book(symbol, limit), 120)
            self._book((v, u), book, size)

    def _lighter(self, u, info):
        # market_stats is hourly percent; REST /funding-rates is 8h-normalized.
        current = info.get('current_funding_rate')
        if current is not None:
            self._rate(('lighter', u), u, float(current) / 100, 1,
                       info.get('daily_quote_token_volume'), 'ws')

    async def _asset_context(self, ex, symbol, u, raw, index):
        # activeAssetCtx carries midPx and funding independently of slow L2 pushes.
        await asyncio.sleep(index * .12)
        while True:
            info = (await asyncio.wait_for(ex.watch_ticker(symbol), 45))['info']
            mid = float(info.get('midPx') or 0)
            self._rate(('hyperliquid', u), raw, info.get('funding'), 1,
                       info.get('dayNtlVlm'), 'ws', mid=mid if 0 < mid < math.inf else None)

    async def _funding(self, v, ex, markets):
        if v == 'hyperliquid':
            tasks = [asyncio.create_task(self._asset_context(ex, symbol, u, raw, index))
                     for index, (symbol, (u, raw, _)) in enumerate(markets.items())]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            return
        if v in ('lighter', 'okx'):
            previous = {}
            while True:
                watch = ex.watch_tickers if v == 'lighter' else ex.watch_funding_rates
                updates = await asyncio.wait_for(watch(list(markets)), RATE_TTL)
                for symbol, tick in updates.items():
                    if symbol not in markets or previous.get(symbol) is tick:
                        continue  # newUpdates=False includes unchanged cached entries
                    previous[symbol] = tick
                    u, raw, _ = markets[symbol]
                    info = tick['info']
                    if v == 'lighter':
                        self._lighter(u, info)
                    else:
                        hours = (int(info['nextFundingTime']) - int(info['fundingTime'])) / 3600000
                        self._rate((v, u), raw, info['fundingRate'], hours, 0, 'ws')
        delay = 2
        while True:
            try:
                await self._rest(v, ex, markets)
                self._error(v, 'funding')
                delay = 2
                await asyncio.sleep(45)
            except Exception as exc:
                self._error(v, 'funding', exc)
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def _rest(self, v, ex, markets):
        # Batch public endpoints only. Keep venue-native symbols and units.

        intervals, volumes = {}, {}
        if v == 'binance':
            intervals = {x['symbol']: x['fundingIntervalHours'] for x in await ex.fapiPublicGetFundingInfo()}
            ticks = {x['symbol']: x for x in await ex.fapiPublicGetPremiumIndex()}
            volumes = {x['symbol']: x.get('quoteVolume') for x in await ex.fapiPublicGetTicker24hr()}
        elif v == 'bybit':
            res = await ex.publicGetV5MarketTickers({'category': 'linear'})
            ticks = {x['symbol']: x for x in res['result']['list']}
        elif v == 'bitget':
            res = await ex.publicMixGetV2MixMarketTickers({'productType': 'USDT-FUTURES'})
            ticks = {x['symbol']: x for x in res['data']}
        else:
            ticks = {x['contract']: x for x in await ex.publicFuturesGetSettleTickers({'settle': 'usdt'})}
        for u, raw, m in markets.values():
            if raw not in ticks:
                continue
            t, info = ticks[raw], m['info']
            if v == 'binance':
                rate, hours, volume = t.get('lastFundingRate'), intervals.get(raw, 8), volumes.get(raw)
            elif v == 'bybit':
                rate, volume = t.get('fundingRate'), t.get('turnover24h')
                hours = t.get('fundingIntervalHour') or float(info['fundingInterval']) / 60
            elif v == 'gate':
                rate, volume = t.get('funding_rate'), t.get('volume_24h_settle')
                hours = float(info['funding_interval']) / 3600
            else:
                rate, hours, volume = t.get('fundingRate'), info['fundInterval'], t.get('usdtVolume')
            self._rate((v, u), raw, rate, hours, volume, 'rest')

    def snapshot(self) -> dict:
        with self._lock:
            now = monotonic()
            data, rates = self._books.copy(), self._rates.copy()
            status: dict = {v: dict(ws=False, books=0, rows=0, targets=self._targets.get(v, 0),
                              error='; '.join(sorted({s for (name, _), s in self._errors.items()
                                                     if name == v}))[:120]) for v in self.venues}
        books, rows = {}, []
        for key, (ts, bids, asks) in sorted(data.items()):
            age = now - ts
            if age > BOOK_TTL:
                continue
            state = status[key[0]]
            state['ws'] = True
            state['books'] += 1
            books[key] = dict(bids=list(map(list, bids)), asks=list(map(list, asks)), age_s=age)
        for key, (updated, row, mid) in sorted(rates.items()):
            rate_age = now - updated
            if rate_age > RATE_TTL:
                continue
            book = books.get(key)
            book_age = book['age_s'] if book else None
            if mid is not None and rate_age <= BOOK_TTL and (not book or rate_age < book_age):
                price, age, source = mid, rate_age, 'ws_ctx_mid'
            elif book:
                price = (book['bids'][0][0] + book['asks'][0][0]) / 2
                age, source = book_age, 'ws_mid'
            else:
                continue
            rows.append(dict(row, mark=price, price_source=source, age_s=age,
                             book_age_s=book_age, rate_age_s=rate_age))
            status[key[0]]['ws'] = True
            status[key[0]]['rows'] += 1
        return dict(rows=rows, books=books, status=status, captured=now)
