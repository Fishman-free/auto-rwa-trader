"""日频模拟策略。id 绑定原账户，owner 只为兼容旧接口，看板按 code 展示。"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from .research import references

ROOT = Path(__file__).resolve().parents[2]

# entry_filter:
#   net        净年化 ≥ 开仓线
#   gross      毛年化 ≥ 开仓线（不看成本，原文口径）
#   persistent 净年化 ≥ 开仓线，且共同样本天数、同向比例均达标
#   weak_week  两周中较弱一周的日均毛费差年化 ≥ 开仓线
# rank_by: net_apr / gross_apr / weak_week
STRATEGIES: dict[str, dict] = {
    "ma_netcarry": {
        "owner": "马珠淇",
        "code": "SIM-01",
        "title": "净费差双阈值",
        "note": (
            "默认按 14 天摊销双腿往返手续费和滑点，净年化达到 8% 才入选，按净年化从高到低开仓。"
            "净年化低于 2% 或持满 14 天平仓。默认最多 5 个标的，每腿目标为本金的 10%，单所名义上限 30%。"
            "按全体标的同涨或同跌 50% 分别汇总不利腿保证金，缺维持率按全部触发估算，较坏方向限初始本金的 1%。"
            "新仓按剩余额度缩量或拒开，续持看原交易腿净费差。旧仓超预算时优先退出保证金占用大的整对，当日不开新仓。"
            "深度不足不假设成交。已知日结最大回撤超过 1% 停开，缺小时数据不能判定通过。"
            "最坏单所保证金仅披露。自动调参可改变开平仓阈值、持仓数和期限，不放宽风险上限。"
        ),
        "source": "本地编号 · config/config.json、engine.py 和 signals.py；无对应周报回测，所列案例为独立参考。",
        "daily_approx": True,
        "params": {
            "entry_filter": "net", "rank_by": "net_apr",
            "open_threshold_apr": 0.08, "close_threshold_apr": 0.02,
            "max_positions": 5, "position_pct": 0.10, "max_venue_pct": 0.30,
            "max_hold_days": 14, "fee_bp": 5.0, "slippage_bp": 2.0,
        },
    },
    "yuan_v3b": {
        "owner": "袁泽生、刘承修（第二组）",
        "code": "W4-G2 v3b",
        "title": "毛费差优先",
        "note": (
            "按当日正毛费差年化从高到低开仓，不要求扣费后盈利。每腿为本金的 10%，最多 10 个标的，单所上限 50%。"
            "持满 42 天平仓；净年化平仓线为 -100%，按默认成本和正毛费差不会触发该线。"
        ),
        "source": "第四周第二组 v3b 的日频近似 · 本地每日选仓，不复现分钟分单。",
        "daily_approx": True,
        "params": {
            "entry_filter": "gross", "rank_by": "gross_apr",
            "open_threshold_apr": 0.0, "close_threshold_apr": -1.0,
            "max_positions": 10, "position_pct": 0.10, "max_venue_pct": 0.50,
            "max_hold_days": 42, "fee_bp": 1.5, "slippage_bp": 0.0,
            "optimize_locked": True,
        },
    },
    "pan_h": {
        "owner": "潘岩",
        "code": "H",
        "title": "费差持续性筛选",
        "note": (
            "取此前 30 天内最近 14 个双腿共同报价日，至少 5 天，其中至少 80% 的费差与今日同向。"
            "将往返成本摊到 7 天，净年化非负才按净年化降序开仓。最多 5 个标的，每腿为本金的 10%，单所上限 30%。"
            "不设固定期限；净年化转负平仓，同向比例下降本身不触发退出。"
        ),
        "source": "第五周 H 历史信号版的日频近似 · 本地不做线性规划和联合压力分配。",
        "daily_approx": True,
        "params": {
            "entry_filter": "persistent", "rank_by": "net_apr",
            "open_threshold_apr": 0.0, "close_threshold_apr": 0.0,
            "max_positions": 5, "position_pct": 0.10, "max_venue_pct": 0.30,
            "max_hold_days": None, "cost_horizon_days": 7,
            "min_history_days": 5, "persistence_min": 0.8,
            "fee_bp": 5.0, "slippage_bp": 2.0, "optimize_locked": True,
        },
    },
    "chen_s5": {
        "owner": "陈子轩",
        "code": "S5",
        "title": "弱周费差排序",
        "note": (
            "取此前 30 天内最近 14 个双腿共同报价日，至少 5 天。按今日方向分别算最近 7 个样本和此前至多 7 个样本的平均年化费差，"
            "取较低值，只有一组时用该组。该值达到 5% 且当日净年化为正，才按该值降序开仓。"
            "最多 3 个标的，每腿为本金的 20%，单所上限 45%。净年化转负或持满 28 天平仓。"
        ),
        "source": "第四周 S5 小时账户的日频近似 · 本地每日筛选，不是每周重选。",
        "daily_approx": True,
        "params": {
            "entry_filter": "weak_week", "rank_by": "weak_week",
            "open_threshold_apr": 0.05, "close_threshold_apr": 0.0,
            "max_positions": 3, "position_pct": 0.20, "max_venue_pct": 0.45,
            "max_hold_days": 28, "min_history_days": 5,
            "fee_bp": 2.0, "slippage_bp": 1.0, "optimize_locked": True,
        },
    },
}

_TWO_WEEKS = (
    "逐一比较各场所组合，要求此前连续 14 个 UTC 日都有两腿费率，两周均与当前方向相同。"
    "空高费率腿、多低费率腿，当前绝对价差不超过 5%，各腿日成交额至少 20 万美元。"
    "每个标的只选预估净年化最高的一对，每腿本金的 10%，单所上限 30%，最多 5 组。"
)
_HISTORY = dict(entry_filter='two_weeks', rank_by='net_apr', open_threshold_apr=0.,
                close_threshold_apr=0., max_positions=5, position_pct=.1, max_venue_pct=.3,
                max_hold_days=None, cost_horizon_days=42, fee_bp=5., slippage_bp=2.,
                optimize_locked=True, max_basis_bp=500, review_days=7, forecast='weak')
STRATEGIES.update({
    'f7_p0': dict(owner='W5', code='F7-P0', title='两周均值固定七日', daily_approx=True,
                  note=_TWO_WEEKS + '每日按两周平均年化减去 7 天摊销成本和 3.85% 机会成本，正值才开仓。持满 7 天平仓，当天不续开同标的。',
                  source='第五周 F7_P0 日频近似 · 按每腿名义估算机会成本，不复现小时波动门槛、保证金分配和分批退出。',
                  params=dict(_HISTORY, forecast='mean', review_days=1, cost_horizon_days=7,
                              max_hold_days=7, fixed_term=True, hurdle=.0385)),
    'l1': dict(owner='W4', code='L1', title='弱周费差周选', daily_approx=True,
               note=_TWO_WEEKS + '自首个结算日起每 7 天重选。较弱一周的年化费差扣除 42 天摊销成本后为正才开仓。复核时原组合落选或预估净费差不再为正则平仓。',
               source='第四周 L1 日频近似 · 用当日盘口和固定名义替代小时量预算，不复现冻结池及小时波动过滤。',
               params=dict(_HISTORY, fee_bp=2., slippage_bp=1.)),
    'cr': dict(owner='W5', code='CR', title='扩池与增量续持', daily_approx=True,
               note=_TWO_WEEKS + '自首个结算日起每 7 天复核，弱周年化扣除 42 天摊销成本与 3.85% 机会成本后为正才开仓。原组合续持免计往返成本；方向失效、基差超限或弱周年化不高于机会成本时平仓。',
               source='第五周 CR 日频近似 · 按本地标的池逐对筛选，未复现原池、线性规划、压力约束和尾仓处理。',
               params=dict(_HISTORY, hurdle=.0385, incremental=True)),
    'sim02': dict(owner='本地实验', code='SIM-02', title='持续费差与价差保护', daily_approx=True,
                  note='多低费率腿、空高费率腿。前 7 天至少 6 天同向，取当前、均值和中位数中最低费差。'
                       '近七日至少三组历史中价，价差偏离中位数或绝对值过大不入场。按七天摊销，'
                       '覆盖双腿往返成本和价差缓冲后净年化至少 8%。每腿最多本金 2%，单所 6%，最多五对。'
                       '每日检查原腿，费差反转、收益衰减、价差恶化或满七天尝试平仓，当天不回补。'
                       '快损预算和日末回撤停开线均为 1%。',
                  source='独立前瞻模拟 · 费率预热不计收益，无同版历史回测。',
                  params=dict(entry_filter='guarded', rank_by='net_apr', optimize_locked=True,
                              position_pct=.02, max_venue_pct=.06, max_positions=5, max_hold_days=7,
                              cost_horizon_days=7, open_threshold_apr=.08, close_threshold_apr=.02,
                              max_basis_bp=30, max_slippage_bp=5, adverse_basis_bp=25)),
})
ORDER = list(STRATEGIES)


def meta(sid: str) -> dict:
    s = STRATEGIES[sid]
    note = (
        "每日每个标的只选跨所年化费差最大的正向组合，做空高费率腿、做多低费率腿。"
        + s["note"]
        + ("先平后开。" if sid == 'ma_netcarry' else "先平后开，平仓信号看同一标的当日最佳组合。")
        + "原两腿均有报价但该标的已无候选时也平仓。"
    )
    if s['params']['entry_filter'] in ('two_weeks', 'guarded'):
        note = s['note']
    refs = [] if sid == 'sim02' else references(sid)
    return {"id": sid, "owner": s["owner"], "code": s["code"], "title": s["title"], "note": note,
            "benchmark": None if sid == 'ma_netcarry' or not refs else refs[0].copy(),
            "source": s["source"], "daily_approx": s["daily_approx"], "references": refs}


def strategy_cfg(base_cfg: dict, sid: str) -> dict:
    """基础配置 + 这套策略覆盖的参数；calendar/optimize 等公共项沿用基础配置。"""
    if sid not in STRATEGIES:
        raise KeyError(f"unknown strategy: {sid}")
    cfg = deepcopy(base_cfg)
    cfg.update(STRATEGIES[sid]["params"])
    cfg["strategy"] = sid
    if cfg.get("cost_horizon_days") is None:
        cfg["cost_horizon_days"] = cfg.get("max_hold_days") or 14
    return cfg


def data_dir(base_dir: str | Path | None = None) -> Path:
    d = Path(base_dir) if base_dir else ROOT / "data" / "paper"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path(sid: str, base_dir: str | Path | None = None) -> Path:
    return data_dir(base_dir) / f"{sid}.db"


def load_registry_json(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
