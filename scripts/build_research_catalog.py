"""从同级研究仓库固定 Git 对象离线重建目录，不读取交易账户或工作树数据。"""
import csv
import io
import json
import math
import os
import subprocess
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent / "rwa-perp-research"
OUTPUT = ROOT / "src/rwa_trader/catalog.json"
W5 = "c5a5a4f6d4036136fcd77bce5974294725dc6565"
GROWTH = "c7656b02d57ec2f50ba5b0586216b8d6b6e0228d"
HOUR = "5d947b726137547aa50f7481bab0f743f438067c"
MINUTE = "dcfa76fd11f2a8f0f3bd7780934742dfda2a4b78"
BASE = "modules/03_funding_forecast/w5_pan/"
HOURLY = "modules/04_execution_capacity/w4_g1_pan/rolling16/v2_review/results/"
G2 = "modules/01_screening_correlation/artifacts/tables/W4_G2v3b_"
DAYS = [(date(2026, 7, 2) + timedelta(days=i)).isoformat() for i in range(90)]


def read(pin, path):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(REPO), "show", f"{pin}:{path}"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
    ).decode("utf-8-sig")


def table(pin, path):
    return csv.DictReader(io.StringIO(read(pin, path)))


def require(ok, code):
    if not ok:
        raise ValueError(f"快照或核算不符：{code}")


def check(actual, expected, code, tolerance=1e-5):
    require(abs(float(actual) - float(expected)) <= tolerance, f"{code}: {actual} != {expected}")


def daily(pin, path):
    groups = defaultdict(list)
    for r in table(pin, path):
        groups[r["case"]].append(r)
    return groups


def verify_days(rows, code, capital, profit):
    require(sorted(r["day"] for r in rows) == DAYS, code)
    net = math.fsum(float(r.get("net", r.get("profit"))) for r in rows)
    check(net, profit, code)
    last = max(rows, key=lambda r: r["day"])
    if "nav" in last:
        check(last["nav"], capital + profit, code)


def record(code, title, capital, profit, dd, rule, source, status, annual, minute=False):
    pct = profit / capital * 100
    require(capital == int(code.rsplit("_", 1)[1][:-1]) * 1_000_000 and dd >= 0, code)
    check(annual, pct * 365 / 90, code, 1e-8)
    return dict(code=code, title=title, capital=capital, profit=profit, return_pct=pct,
                annual_pct=pct * 365 / 90, dd_pct=dd,
                dd_label="分钟最大回撤" if minute else "小时最大回撤", rule=rule,
                period=f"{DAYS[0]} 至 {DAYS[-1]}（UTC，90 天）", source=f"{source} · {code}",
                status="；".join(status))


MODELS = {"P0": "14 天均值", "P1": "1 天岭回归", "P2": "3 天岭回归", "P3": "7 天岭回归",
          "P4": "弱周日均值", "P5": "稳定性混合预测"}


def strategy(c):
    m, p, hold = c["model"], c["policy"], c["hold"]
    policy = {"fixed": f"固定 {hold} 天", "renew": f"每 {hold} 天续评",
              "greedy": "每日收益排序", "lp": "每日线性规划"}[p]
    parts = ["每日按过去 14 天普通费差均值定方向，新仓要求两周同向、基差中位数绝对值≤5%、年化波动≤18%。"]
    if m == "P5":
        parts.append("近 7 天与 14 天同向且近周至少 5 天同向时，等权混合 7 天岭回归和弱周日均值，否则只用前者。")
    if m in ("P1", "P2", "P3", "P5"):
        parts.append("岭回归预测未来日均费差，成熟样本不足 100 条时回退至历史均值。")
    if m == "P0":
        parts.append("以 14 天均值估算费差。")
    elif c["direct"]:
        parts.append(f"直接按{MODELS[m]}估值和分配。")
    else:
        parts.append(f"按历史均值排序，{MODELS[m]}只额外否决不合算的新仓。")
    parts.append(f"新增量按最多 {c['budget']} 天收入覆盖双腿往返成本及占资利息，余期不足 {hold} 天不开新仓。")
    if p == "fixed":
        parts.append(f"从下单日计满 {hold} 天开始退出，不续持，成交可跨日。")
    elif p == "renew":
        parts.append(f"每 {hold} 天到期复核，同向且历史费差扣占资利息仍为正才续持原量。")
    else:
        parts.append("每日分开评估续持增量收益与新增仓，反向先退。")
        parts.append("线性规划分配占资。" if p == "lp" else "按单位占资净收益从高到低分配。")
        parts.append("原仓以持有量为上限，不主动加仓。" if c.get("sticky") else "按最新容量重定仓量。")
    if c["vol"]:
        parts.append("用两腿较高的 20 日波动率缩量，日波动超过 1% 时按比例下调。")
    if c["stress"]:
        scope = "跨档联合" if c.get("joint") else "分档"
        parts.append(f"按 {c.get('adverse', 50)}% 跳变做{scope}压力约束，计划快损上限为净值的 0.8%。")
    if c.get("name_risk"):
        parts.append("单标的快损另限净值的 0.25%。")
    if c.get("prefund"):
        parts.append("估算机会成本时计入压力补款准备金。")
    if c.get("liquidity", "none") != "none":
        scope = "新仓和旧仓" if c["liquidity"] == "trim" else "新仓"
        parts.append(f"{scope}受前 14 天日可成交量第 10 百分位限制。")
    if c["lev_mode"] == "ladder":
        parts.append("采用阶梯杠杆，按保证金的 1.5 倍占资。")
    if c["ban"]:
        parts.append("排除 " + "、".join(c["ban"]) + "。")
    if c["volume"] == 0.5:
        parts.append("预估容量和成交上限减半。")
    if c["delay"]:
        parts.append("下单延后 1 小时。")
    if not c.get("fee_mult", 1):
        parts.append("免手续费。")
    if c["mult"] != 1:
        parts.append({0: "免冲击。", 0.5: "冲击减半。", 2: "冲击加倍。"}[c["mult"]])
    return f"{MODELS[m]}与{policy}", "".join(parts)


def expansion(c):
    mode = c["mode"]
    title = {"CR": "弱周排序与三日容量", "CRTwo": "弱周排序与低量两日上限", "CB": "严格选池与联合补款约束"}[mode]
    rule = (f"每 {c['clock']} 天复核扩池双永续。新仓要求前两周费差同向，按较弱一周日均费差扣除摊销往返成本，"
            "按单位占资收益排序，只增持优于现金的组合。优先保留同向且均值为正的旧仓。")
    if mode == "CB":
        rule += ("仅用非代理保证金档和有直接冲击曲线的组合，14 天内至少 10 天同向，最多摊销 14 天。"
                 "预留联合压力补款；近 3 天和 7 天均值都不为正则退出。")
    else:
        rule += ("近 14 天非商品至少 8 天、商品至少 10 天同向，剔除顺向基差标准分超过 1.5 的新仓。"
                 "商品最多摊销 42 天，非商品最多 90 天，均不超过退出前剩余天数。以日可成交量中位数的三倍为上限。")
        if mode == "CRTwo":
            rule += "非商品再限为日可成交量下四分位数的两倍。"
    return title, rule + "最后 14 天集中退出，减仓时避免留下不足最小单量的尾仓。"


def fifth_week(growth=False):
    pin = GROWTH if growth else W5
    if growth:
        path = BASE + "growth/accounts.csv"
        configs = {r["mode"]: r for r in table(pin, BASE + "growth/rules.csv") if r["stage"] == "lot23"}
        days = daily(pin, BASE + "growth/daily.csv")
        source = f"第五周扩容 · {pin[:8]} · {path}、growth/rules.csv（lot23）、growth/daily.csv"
    else:
        path = BASE + "results/07_accounts.csv"
        configs = json.loads(read(pin, BASE + "config/accounts.json"))
        days = daily(pin, BASE + "results/focus_daily.csv")
        require(len(days) == 62 and days.keys() <= configs.keys(), path)
        source = f"第五周 · {pin[:8]} · {path}、config/accounts.json、src/strategy.py"
    for r in table(pin, path):
        code, profit = r["case"], float(r["profit"])
        require(r["status"] == "closed" and abs(float(r["residual"])) <= 1e-7, code)
        net = sum(float(r[k]) for k in ("ordinary", "special", "basis", "interest"))
        check(net - float(r["fees"]) - float(r["impact"]), profit, code)
        check(r["mtm"], profit, code)
        status = ["探索性回放，非正式验证"]
        if growth:
            capital = int(r["size"]) * 1_000_000
            c = configs[r["mode"]]
            require(r["stage"] == "lot23" and c["config_sha"] == r["config_sha"], code)
            require(abs(float(r["residual_qty"])) <= 1e-7 and code in days, code)
            title, rule = expansion(c)
            if int(r["unknown_band_hours"]):
                status.append("存在未知保证金档")
            if float(r["topup_gap"]) > 0:
                status.append(f"压力补款缺口峰值 {float(r['topup_gap']):,.2f} 美元")
            if int(r["call_hours"]):
                status.append(f"现金检查触发 {r['call_hours']} 小时")
            stress = float(r["fast50_pct"])
        else:
            capital = int(float(r["capital"]))
            c = configs[code]
            require(all(str(c[k]) == r[k] for k in ("budget", "hold", "model", "policy")), code)
            require(r["invalid"] == r["leg_breaches"] == "0", code)
            title, rule = strategy(c)
            if r["stage"] == "12":
                status.append("反事实重选仓，非固定成交重估")
            if not int(r["leg_fills"]):
                status.append("无成交，仅现金利息")
            elif r["local_gate"] != "True":
                status.append("未通过本地风险筛选")
            if code not in days:
                status.append("仅核对账户汇总，无逐日表")
            stress = float(r["joint_fast50_pct"])
        if stress > 1:
            status.append(f"50% 跳变快损 {stress:.2f}%（非历史回撤）")
        if int(r["force_hours"]):
            status.append(f"强制风控触发 {r['force_hours']} 小时")
        if code in days:
            verify_days(days[code], code, capital, profit)
        ref = source + ("、results/focus_daily.csv" if not growth and code in days else "")
        yield record(code, title, capital, profit, float(r["dd_hour_pct"]), rule, ref, status, r["annual_pct"])


def fourth_week():
    days = daily(HOUR, HOURLY + "daily578.csv")
    source = f"第四周 · 小时582 · {HOUR[:8]} · {HOURLY}summary582.csv、daily578.csv"
    for r in table(HOUR, HOURLY + "summary582.csv"):
        code = r["case"]
        if r["family"] != "hour" or not code.startswith(("L1_", "S5_")):
            continue
        capital, profit = int(float(r["capital_usd"])), float(r["profit"])
        verify_days(days[code], code, capital, profit)
        hours = 24 if code.startswith("L1_") else 48
        rule = ("每周从 37 对双永续中按过去 14 天普通费差定方向，剔除基差偏离或波动过大的组合。"
                "保留合格同向旧仓，按弱周日均费差扣除摊销成本后的单位占资收益排序，最多摊销 42 天。"
                f"目标量按 {hours} 个典型小时估算，每腿限相邻两小时较小成交量的 5%。")
        yield record(code, f"弱周选仓与 {hours} 小时目标量", capital, profit, float(r["dd_hour_pct"]),
                     rule, source, ["小时原回放，非固定成交重估"], r["annual_pct"])
    days = daily(MINUTE, G2 + "daily_net.csv")
    source = f"第四周 · G2旧 · {MINUTE[:8]} · {G2}comparison.csv、W4_G2v3b_daily_net.csv"
    for r in table(MINUTE, G2 + "comparison.csv"):
        code, capital, profit = r["case"], int(float(r["capital"])), float(r["net"])
        require(code.startswith("w4g2v3b_") and not float(r["residual_gross"]), code)
        check(sum(float(r[k]) for k in ("funding", "price", "interest", "fee", "impact")), profit, code)
        verify_days(days[code], code, capital, profit)
        rule = ("7 月 2 日和 8 月 16 日按过去 42 天正毛费差降序选仓，预测有覆盖时可否决。"
                "逐分钟按现金、保证金和成交量限制建仓。决策满 42 天开始退出；满 7 天后，若近 7 天实收资金费为负则次日提前退出。")
        status = ["分钟原回放，含合成腿、优惠费率与零冲击假设"]
        if int(r["halt_days"]):
            status.append(f"停开仓 {r['halt_days']} 天")
        yield record(code, "毛费差排序与现金约束", capital, profit, float(r["dd_pct"]), rule,
                     source, status, float(r["annual"]) * 100, minute=True)


def build():
    main, growth, old = list(fifth_week()), list(fifth_week(True)), list(fourth_week())
    require((len(main), len(growth), len(old)) == (476, 12, 10), "账户数")
    rows = main + growth + old
    require(len(set(r["code"] for r in rows)) == len(rows), "账户编号重复")
    return rows


if __name__ == "__main__":
    rows = build()
    OUTPUT.write_text(json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                      encoding="utf-8", newline="\n")
    print(f"{len(rows)} 个原回放账户：{OUTPUT}")
