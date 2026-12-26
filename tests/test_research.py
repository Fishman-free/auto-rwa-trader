"""只读核对看板档案，不启动交易循环或连接账户库。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rwa_trader import strategies  # noqa: E402


def test_public_strategy_fields_preserve_legacy_identity():
    expected = {
        "ma_netcarry": ("SIM-01", "马珠淇", ("8%", "2%", "14 天", "调参")),
        "yuan_v3b": ("W4-G2 v3b", "袁泽生、刘承修（第二组）", ("毛", "42 天", "-100%")),
        "pan_h": ("H", "潘岩", ("5 天", "80%", "7 天", "不设固定期限")),
        "chen_s5": ("S5", "陈子轩", ("每日", "5 天", "5%", "28 天")),
        "f7_p0": ("F7-P0", "W5", ("两周平均", "7 天", "3.85%")),
        "l1": ("L1", "W4", ("较弱一周", "7 天", "42 天")),
        "cr": ("CR", "W5", ("续持", "42 天", "3.85%")),
        "sim02": ("SIM-02", "本地实验", ("7 天", "价差", "成本", "反转")),
    }
    assert strategies.ORDER == list(expected)
    for sid, (code, owner, rules) in expected.items():
        m = strategies.meta(sid)
        assert (m["id"], m["owner"]) == (sid, owner)
        assert m.get("code") == code
        assert m["daily_approx"] and m["source"] and m["title"]
        assert code not in m["title"]
        assert all(text in m["note"] for text in (*rules, "平仓", "单所"))
        public = json.dumps({k: v for k, v in m.items() if k not in ("owner", "id")}, ensure_ascii=False)
        assert not any(name in public for name in ("马珠淇", "袁泽生", "刘承修", "潘岩", "陈子轩"))


def test_weekly_accounts_match_original_capital_and_drawdown_frequency():
    # 分档核对原回放的净利润（美元）、简单年化和盘中回撤（百分数）。
    expected = {
        "ma_netcarry": {
            "F7_P2_100M": (100_000_000, 966405.88, 3.9193, 0.0176),
            "CR_10M": (10_000_000, 208879.94, 8.4712, 0.6826),
            "CR_100M": (100_000_000, 1316323.39, 5.3384, 0.1254),
        },
        "yuan_v3b": {"w4g2v3b_10m": (10_000_000, 141088.10, 5.7219, 0.1392)},
        "pan_h": {"H_P0_100M": (100_000_000, 968378.12, 3.9273, 0.0060)},
        "chen_s5": {
            "S5_5M": (5_000_000, 92635.08, 7.5137, 0.6793),
            "L1_10M": (10_000_000, 163987.27, 6.6506, 0.6637),
        },
    }
    for sid, accounts in expected.items():
        refs = strategies.meta(sid).get("references")
        assert isinstance(refs, list)
        assert [r["code"] for r in refs] == list(accounts)
        for r in refs:
            capital, profit, annual, dd = accounts[r["code"]]
            assert r["capital"] == capital
            assert round(r["return_pct"] * capital / 100, 2) == profit
            assert round(r["annual_pct"], 4) == round(r["return_pct"] * 365 / 90, 4) == annual
            assert round(r["dd_pct"], 4) == dd
            assert r["dd_label"] == ("分钟最大回撤" if sid == "yuan_v3b" else "小时最大回撤")
            assert "2026-07-02" in r["period"] and "2026-09-29" in r["period"]
            assert r["code"] in r["source"] and r["title"] and r["rule"]
            if sid == "ma_netcarry":
                assert "独立" in r["rule"]
        refs[0]["capital"] = 0
        assert strategies.meta(sid)["references"][0]["capital"] > 0
