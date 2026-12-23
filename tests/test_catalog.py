"""研究目录离线契约；不依赖研究仓库也可核验发布文件。"""
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "src/rwa_trader/catalog.json"


def test_original_replay_catalog():
    assert CATALOG.is_file(), "缺少研究账户目录"
    rows = json.loads(CATALOG.read_text(encoding="utf-8"))
    by_code = {r["code"]: r for r in rows}
    assert len(rows) == len(by_code) == 518
    for size in (5, 10, 50, 100):
        for prefix in ("Income", "Protected", "G2_cap25_3bp", "G2_cap25_实际费率", "G2_cap8_3bp"):
            r = by_code[f"{prefix}_{size}M"]
            assert ("cda9d11d" if prefix.startswith("G2") else "a292facc") in r["source"]
            assert ("单列对照" if prefix in ("G2_cap25_实际费率", "G2_cap8_3bp") else "联测基准") in r["status"]
    for size, perp, total in [(5, 25, 38), (10, 31, 47)]:
        status = by_code[f"G2_cap25_3bp_{size}M"]["status"]
        assert f"仅永续 {perp} 天" in status and f"含现货 {total} 天" in status
        assert "不可实现，不参与比较" in status
    for size in (50, 100):
        assert "32.44%" in by_code[f"G2_cap25_3bp_{size}M"]["status"]
    for size in (5, 10, 50, 100):
        for name in ("G2_cap25_3bp", "Income", "Protected"):
            status = by_code[f"{name}_{size}M"]["status"]
            assert ("两项通过" if name == "Protected" else "未通过") in status
            assert "最坏单所" in status and "快损" in status and "日末回撤" in status
    assert "1.1015%" in by_code["Protected_50M"]["status"]
    assert "5.8277%" in by_code["G2_cap25_3bp_100M"]["status"]
    assert "重新选仓" in by_code["G2_cap25_实际费率_100M"]["rule"]
    assert round(by_code["G2_cap25_实际费率_100M"]["annual_pct"], 4) == 3.9332
    assert round(by_code["Income_100M"]["profit"], 2) == 1343251.15
    pins = {"c5a5a4f6": 476, "c7656b02": 12, "5d947b72": 6, "dcfa76fd": 4}
    assert Counter(pin for r in rows for pin in pins if pin in r["source"]) == pins
    for code, r in by_code.items():
        assert r["capital"] in (5_000_000, 10_000_000, 50_000_000, 100_000_000)
        assert r["period"] == "2026-07-02 至 2026-09-29（UTC，90 天）"
        assert r["return_pct"] == r["profit"] / r["capital"] * 100
        assert r["annual_pct"] == r["return_pct"] * 365 / 90
        assert r["dd_label"] == ("分钟最大回撤" if code.startswith("w4g2v3b_") else "小时最大回撤")
        assert 0 <= r["dd_pct"] < 100 and r["title"] and r["rule"] and r["status"]
        assert code in r["source"] and ".csv" in r["source"]
    for code, profit, dd in [
        ("H_P0_100M", 968378.1221713572, 0.0059648503561104),
        ("F7_P2_100M", 966405.8809919952, 0.017601776191356),
        ("CR_10M", 208879.9430691488, 0.6825876214993976),
        ("S5_5M", 92635.07593420427, 0.6792780416417732),
        ("L1_10M", 163987.26562571898, 0.6636717630929878),
        ("w4g2v3b_10m", 141088.10157757252, 0.1391932711342303),
    ]:
        assert abs(by_code[code]["profit"] - profit) < 1e-6
        assert abs(by_code[code]["dd_pct"] - dd) < 1e-12


def test_separate_reselection_and_cash_only_from_risk_cases():
    rows = json.loads(CATALOG.read_text(encoding="utf-8"))
    accounts = {r["code"]: r for r in rows}
    assert sum("仅核对账户汇总" in r["status"] for r in rows) == 414
    assert sum("无成交" in r["status"] for r in rows) == 24
    assert sum("反事实重选仓" in r["status"] for r in rows) == 32
    assert "仅现金利息" in accounts["F1_P0_5M"]["status"]
    assert "免手续费" in accounts["Dfree_P3_10M"]["rule"]
    assert "免冲击" in accounts["Dfree_P3_10M"]["rule"]
    assert "压力补款缺口" in accounts["CR_10M"]["status"]
    assert "压力补款缺口" not in accounts["CR_100M"]["status"]
    assert "下四分位数" in accounts["CRTwo_10M"]["rule"]
    assert "停开仓 30 天" in accounts["w4g2v3b_50m"]["status"]
    assert "24 个典型小时" in accounts["L1_10M"]["rule"]
    assert "48 个典型小时" in accounts["S5_10M"]["rule"]


def test_rebuild_if_research_objects_available():
    import runpy
    from unittest import SkipTest

    builder = runpy.run_path(str(ROOT / "scripts/build_research_catalog.py"))
    if not (builder["REPO"] / ".git").exists():
        raise SkipTest("完整重建需要同级研究仓库")
    assert builder["build"]() == json.loads(CATALOG.read_text(encoding="utf-8"))

