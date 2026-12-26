"""双腿全成或全拒的纸面撮合；数量是标的单位，金额是 USD。"""
import math

from . import guarded, signals


def sweep(book, buy, amount, *, quote, sizes=None):
    """开仓按报价币预算扫单；平仓按开仓时的实际标的数量反向扫单。"""
    if not book or not 0 <= book.get('age_s', math.inf) <= 15:
        return None
    bids, asks = book.get('bids'), book.get('asks')
    if not bids or not asks or not 0 < bids[0][0] < asks[0][0]:
        return None
    mid = (asks[0][0] + bids[0][0]) / 2
    levels = asks if buy else bids
    remaining, value, qty = amount, 0., 0.
    previous = levels[0][0]
    for i, (price, size, *_) in enumerate(levels):
        if not (price > 0 and size > 0 and math.isfinite(price) and math.isfinite(size)):
            return None
        if (price < previous if buy else price > previous):
            return None
        previous = price
        if sizes is not None:
            size = sizes.get(i, size)
        take = min(size, remaining / price if quote else remaining)
        if sizes is not None:
            sizes[i] = size - take
        value += price * take
        qty += take
        remaining -= price * take if quote else take
        if remaining <= amount * 1e-12:
            vwap = value / qty
            return dict(mark=vwap, notional=value, slip_bp=abs(vwap / mid - 1) * 1e4,
                        bid=bids[0][0], ask=asks[0][0], book_age_s=book['age_s'])
    return None


def match(pair, notional, cfg, books, *, opening, marks, remaining=None):
    legs = []
    pending = {}  # 仅复制本次触及的盘口侧，双腿都通过才提交；盘中估值不扣量。
    for leg in ('long', 'short'):
        venue = pair[leg + '_venue']
        fee_bp = signals.leg_fee_bp(cfg, venue, pair.get('underlying'))
        qty = None if opening else notional / pair['entry_' + leg + '_mark']
        if books is None:  # only the explicit, offline snapshot path
            fill = dict(mark=marks[leg], notional=notional, slip_bp=cfg['slippage_bp'])
            cost = fee_bp + cfg['slippage_bp']
        else:
            buy = (leg == 'long') == opening
            key = (venue, pair['underlying'], buy)
            if remaining is not None:
                pending[key] = remaining.get(key, {}).copy()
            fill = sweep(books.get((venue, pair['underlying'])), buy,
                         notional if opening else qty, quote=opening, sizes=pending.get(key))
            if not fill:
                return None
            if cfg.get('entry_filter') == 'guarded':
                # 独立中价可能比盘口更新。开仓、减仓和退出都按较大偏移复核。
                ref = pair[leg + '_mark'] if opening else marks[leg]
                if not math.isfinite(ref) or ref <= 0:
                    return None
                fill['slip_bp'] = max(fill['slip_bp'], abs(fill['mark'] / ref - 1) * 1e4)
                if guarded.exceeds_bp(fill['slip_bp'], cfg['max_slippage_bp']):
                    return None
            elif fill['slip_bp'] > cfg.get('max_slippage_bp', 100):
                return None
            cost = fee_bp  # VWAP already includes spread + book impact
        legs.append(dict(fill, leg=leg, venue=venue, fee=fill['notional'] * cost / 1e4))
    if remaining is not None:
        remaining.update(pending)
    return legs


def record(store, day, pid, action, legs):
    for f in legs:
        key = (day, pid, f['leg'], f['venue'], action)
        store.x('INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)',
                key + (f['notional'], f['mark'], f['fee']))
        # 同一事务附记扫单用的原始盘口；离线模型无盘口，不以估值价代填。
        store.x('INSERT INTO fill_quotes VALUES(?,?,?,?,?,?,?,?)',
                key + (f.get('bid'), f.get('ask'), f.get('book_age_s')))
        store.log(day, 'info', f"#{pid} {action} {f['leg']} {f['venue']} "
                  f"均价 {f['mark']:.6f} 单腿成本 {f['fee']:.4f} 滑点 {f['slip_bp']:.3f} bp")


def price_pnl(pos, long_price, short_price):
    return pos['notional'] * (long_price / pos['entry_long_mark'] - short_price / pos['entry_short_mark'])
