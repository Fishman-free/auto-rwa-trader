"""策略档案：每个人一套参数口径，各自一个模拟盘账户（data/paper/<id>.db）。

本机器人只有日频公开行情，下面每套都是按研究文档口径做的日频近似，不是原文分钟级回测的复刻。
owner 是原文作者；口径来源写在 source 字段里。
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# entry_filter:
#   net        净年化 ≥ 开仓线
#   gross      毛年化 ≥ 开仓线（不看成本，原文口径）
#   persistent 净年化 ≥ 开仓线，且过去 14 天同向，至少 min_history_days 天
#   weak_week  两周中较弱一周的日均毛费差年化 ≥ 开仓线
# rank_by: net_apr / gross_apr / weak_week
STRATEGIES: dict[str, dict] = {
    "ma_netcarry": {
        "owner": "马珠淇",
        "title": "净 carry 阈值",
        "note": "跨所资金费差扣掉往返成本后，净年化过线才开仓；净年化跌破平仓线或持有满 14 天退出。",
        "source": "auto-rwa-trader 默认骨架（W5 自动化口径）",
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
        "title": "W4-G2 v3b：毛 carry 排序，固定 42 天",
        "note": "全池按毛资金费降序选仓，不看成本门槛；固定持有 42 天；顶档费率、TWAP 零冲击。",
        "source": "modules/01_screening_correlation/artifacts/reports/W4_G2_REPORT.md（v3b/v3d）",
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
        "title": "H：14 天方向一致，7 天预期覆盖成本",
        "note": "过去 14 天费差方向一致，且预期 7 天的资金费能覆盖往返成本才建仓；已有仓只要继续持有仍划算就不卖，不设固定到期。",
        "source": "modules/03_funding_forecast/w5_pan/研究报告.md（H 策略）",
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
        "title": "S5：每周重扫，按较弱一周的费差排序",
        "note": "每周重扫一次，用过去两周中较弱一周的日均费差排序，旧仓可续持；500 万档原文年化 7.51%。",
        "source": "潘岩 W4 组长摘用 · 陈子轩 20261218 扩池重选（L1/S5）",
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

ORDER = ["ma_netcarry", "yuan_v3b", "pan_h", "chen_s5"]


def meta(sid: str) -> dict:
    s = STRATEGIES[sid]
    return {"id": sid, "owner": s["owner"], "title": s["title"], "note": s["note"],
            "source": s["source"], "daily_approx": s["daily_approx"]}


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
